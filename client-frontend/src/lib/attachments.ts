/**
 * 聊天附件：类型校验、上传与 assistant-ui 适配器。
 *
 * ## 为什么先上传、消息里只带 id
 *
 * 聊天历史每轮全量回放。把图片 base64 塞进消息，第二轮就要重发一遍：一张 10MB 的图
 * 变成 13MB JSON，六张直接撞穿 32MB 请求体上限，而模型每轮都会重新收到同样的字节。
 * 上传一次、消息里只带 id，回放时服务端从对象存储读原件——请求体只有几百字节。
 *
 * ## 校验为什么在前端也做一遍
 *
 * 服务端才是权威（魔数、UTF-8、大小都由它最终判定）。这里先查一遍只是为了**即时**
 * 告诉用户「这个文件不行」：等上传完再被 400 拒绝，用户已经等了十几秒。两边的规则
 * 必须一致，所以下面的大小/扩展名与 `app/services/attachments/validators.py` 对齐。
 */

import type { AttachmentAdapter, CompleteAttachment, PendingAttachment } from '@assistant-ui/react';

import { API_BASE_URL, newId } from './constants';
import { apiFetch, readErrorDetail } from './api';
import { notify } from './toast';
import type { MessageAttachment } from '../types';

/** 与后端 `validators.py` 的图片/文本白名单逐项一致。 */
export const ATTACHMENT_ACCEPT = [
  'image/png',
  'image/jpeg',
  'image/webp',
  'image/gif',
  '.txt',
  '.md',
  '.markdown',
  '.csv',
  '.json',
  '.log',
  '.yml',
  '.yaml',
  '.xml',
  '.tsv',
  '.py',
  '.ts',
  '.tsx',
  '.js',
  '.jsx',
  '.mjs',
  '.cjs',
  '.go',
  '.rs',
  '.java',
  '.c',
  '.h',
  '.cpp',
  '.cc',
  '.hpp',
  '.cs',
  '.rb',
  '.php',
  '.swift',
  '.kt',
  '.kts',
  '.scala',
  '.sql',
  '.sh',
  '.bash',
  '.zsh',
  '.toml',
  '.ini',
  '.cfg',
  '.conf',
  '.vue',
].join(',');

/** 与 `settings.attachment_max_bytes` 的默认值一致。 */
export const ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024;
/** 与 `settings.attachment_max_text_bytes` 的默认值一致。 */
export const ATTACHMENT_MAX_TEXT_BYTES = 256 * 1024;
/** 与 `settings.attachment_max_per_message` 的默认值一致。 */
export const ATTACHMENT_MAX_PER_MESSAGE = 6;
/**
 * 发送前把过大的图片缩到这个尺寸/体积以内。
 *
 * 服务端允许 10 MB，但**上游**不一定：Anthropic 单张图片上限 5 MB，一张手机原图
 * 直接发过去会整轮 400，用户只看到「模型不可用」。2048px + JPEG 0.85 对识别文字、
 * 截图、照片都够用，体积通常落在 1 MB 以内。
 */
export const ATTACHMENT_IMAGE_MAX_DIMENSION = 2048;
export const ATTACHMENT_IMAGE_TARGET_BYTES = 4 * 1024 * 1024;

const IMAGE_MIME_BY_EXTENSION: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
};

const TEXT_EXTENSIONS = new Set([
  'txt',
  'md',
  'markdown',
  'csv',
  'json',
  'log',
  'yml',
  'yaml',
  'xml',
  'tsv',
  'py',
  'ts',
  'tsx',
  'js',
  'jsx',
  'mjs',
  'cjs',
  'go',
  'rs',
  'java',
  'c',
  'h',
  'cpp',
  'cc',
  'hpp',
  'cs',
  'rb',
  'php',
  'swift',
  'kt',
  'kts',
  'scala',
  'sql',
  'sh',
  'bash',
  'zsh',
  'toml',
  'ini',
  'cfg',
  'conf',
  'vue',
]);

export type AttachmentKind = 'image' | 'text';

/** 上传成功的回执（后端 `/api/attachments` 的形状）。 */
export interface UploadedAttachment {
  id: string;
  name: string;
  content_type: string;
  size: number;
  kind: AttachmentKind;
}

/** 一个文件的展示名、类别与大小上限；`inspectAttachment` 的返回。 */
export interface InspectedAttachment {
  name: string;
  kind: AttachmentKind;
  contentType: string;
  maxBytes: number;
}

function extensionOf(name: string): string {
  const dot = name.lastIndexOf('.');
  return dot >= 0 ? name.slice(dot + 1).toLowerCase() : '';
}

async function readHead(file: File, bytes = 16): Promise<Uint8Array> {
  return new Uint8Array(await file.slice(0, bytes).arrayBuffer());
}

function sniffImageMime(head: Uint8Array): string | null {
  const at = (index: number): number => head[index] ?? -1;
  if (
    head.length >= 8 &&
    at(0) === 0x89 &&
    at(1) === 0x50 &&
    at(2) === 0x4e &&
    at(3) === 0x47 &&
    at(4) === 0x0d &&
    at(5) === 0x0a &&
    at(6) === 0x1a &&
    at(7) === 0x0a
  ) {
    return 'image/png';
  }
  if (at(0) === 0xff && at(1) === 0xd8 && at(2) === 0xff) return 'image/jpeg';
  const ascii = (start: number, length: number): string =>
    String.fromCharCode(...Array.from(head.slice(start, start + length)));
  if (ascii(0, 6) === 'GIF87a' || ascii(0, 6) === 'GIF89a') return 'image/gif';
  if (ascii(0, 4) === 'RIFF' && ascii(8, 4) === 'WEBP') return 'image/webp';
  return null;
}

/**
 * 查一个文件是否可上传，不做网络请求。
 *
 * 抛出的错误文案直接给用户看：说清是「类型不支持」「不是真图片」「太大」，用户才知道
 * 下一步改什么。
 */
export async function inspectAttachment(file: File): Promise<InspectedAttachment> {
  const name = file.name || '附件';
  const extension = extensionOf(name);
  const imageMime = IMAGE_MIME_BY_EXTENSION[extension];

  if (imageMime) {
    const head = await readHead(file);
    const actual = sniffImageMime(head);
    if (actual !== imageMime) {
      throw new Error(`「${name}」的扩展名和内容不一致，请选择真实的图片文件。`);
    }
    if (file.size > ATTACHMENT_MAX_BYTES) {
      throw new Error(`图片「${name}」超过 ${ATTACHMENT_MAX_BYTES / (1024 * 1024)} MB 上限。`);
    }
    return { name, kind: 'image', contentType: actual, maxBytes: ATTACHMENT_MAX_BYTES };
  }

  if (TEXT_EXTENSIONS.has(extension)) {
    if (file.size > ATTACHMENT_MAX_TEXT_BYTES) {
      throw new Error(`文本文件「${name}」超过 ${ATTACHMENT_MAX_TEXT_BYTES / 1024} KB 上限。`);
    }
    const head = await readHead(file, 512);
    if (head.includes(0)) {
      throw new Error(`「${name}」不是可读文本（包含二进制数据）。`);
    }
    return { name, kind: 'text', contentType: 'text/plain', maxBytes: ATTACHMENT_MAX_TEXT_BYTES };
  }

  const supported = [...Object.keys(IMAGE_MIME_BY_EXTENSION), ...TEXT_EXTENSIONS].join('、');
  throw new Error(`不支持这种文件类型。支持：${supported}。`);
}

/**
 * 超过尺寸/体积的图片在浏览器里重编码；其他情况原样返回。
 *
 * 失败（浏览器不支持 createImageBitmap、canvas 被策略禁用、解码失败）一律退回原文件：
 * 缩图是提高成功率的优化，不能因为它自己失败而让用户发不出图。
 */
export async function shrinkImageForUpload(file: File): Promise<File> {
  if (!file.type.startsWith('image/')) return file;
  if (typeof createImageBitmap !== 'function' || typeof document === 'undefined') return file;

  let bitmap: ImageBitmap | null = null;
  try {
    bitmap = await createImageBitmap(file);
    const longest = Math.max(bitmap.width, bitmap.height);
    if (longest <= ATTACHMENT_IMAGE_MAX_DIMENSION && file.size <= ATTACHMENT_IMAGE_TARGET_BYTES) {
      return file;
    }

    const scale = Math.min(1, ATTACHMENT_IMAGE_MAX_DIMENSION / longest);
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const context = canvas.getContext('2d');
    if (!context) return file;
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);

    const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.85));
    if (!blob || blob.size >= file.size) return file;

    const base = file.name.replace(/\.[^.]+$/, '') || '图片';
    return new File([blob], `${base}.jpg`, { type: 'image/jpeg' });
  } catch {
    return file;
  } finally {
    bitmap?.close();
  }
}

/** 附件原件的同源 URL。`<img src>` 与下载链接都用它，鉴权靠会话 cookie。 */
export function attachmentUrl(id: string): string {
  return `${API_BASE_URL}/api/attachments/${encodeURIComponent(id)}`;
}

/**
 * 附件 id → 服务端返回的字节数。
 *
 * assistant-ui 的 `CompleteAttachment` 没有 size 字段，而回放历史需要按总字节裁剪
 * （否则 24 张图会把服务端的读取上限顶穿）。上传回执里有真实大小，记在模块 Map 里；
 * 落库/同步之后走 `MessageAttachment.size`，刷新页面也不丢。
 */
const uploadedAttachmentSizes = new Map<string, number>();

/** 把文件上传到服务端，拿到附件 id 与服务端认定的类型。 */
export async function uploadAttachment(file: File, signal?: AbortSignal): Promise<UploadedAttachment> {
  const response = await apiFetch(`/api/attachments?filename=${encodeURIComponent(file.name || '附件')}`, {
    method: 'POST',
    // 传 File 作为 body：浏览器自己带 multipart 边界不需要，这里就是原始字节 + 声明的 MIME。
    headers: file.type ? { 'Content-Type': file.type } : undefined,
    body: file,
    signal,
  });

  if (!response.ok) {
    const detail = await readErrorDetail(response);
    throw new Error(detail || `上传失败（HTTP ${response.status}）`);
  }
  const uploaded = (await response.json()) as UploadedAttachment;
  uploadedAttachmentSizes.set(uploaded.id, uploaded.size);
  return uploaded;
}

/**
 * assistant-ui 附件适配器。
 *
 * `add` 只做本地校验并返回「待发送」；真正的上传发生在 `send`（用户点发送时）。这样
 * 用户挑错文件、删掉、再重挑，都不会在服务端留下孤儿对象。上传失败时 assistant-ui
 * 会把附件退回输入框并显示 `status.message`，用户可以直接重试。
 */
export const serverAttachmentAdapter: AttachmentAdapter = {
  accept: ATTACHMENT_ACCEPT,

  async add({ file }): Promise<PendingAttachment> {
    // 校验失败必须当场提示：适配器抛错后 assistant-ui 只把它当「添加被拒绝」，
    // 不展示原因，用户会以为点击没生效。
    try {
      const inspected = await inspectAttachment(file);
      return {
        id: newId('att'),
        type: inspected.kind === 'image' ? 'image' : 'document',
        name: inspected.name,
        contentType: inspected.contentType,
        file,
        status: { type: 'requires-action', reason: 'composer-send' },
      };
    } catch (err) {
      notify('error', err instanceof Error ? err.message : '这个文件无法添加');
      throw err;
    }
  },

  async remove(): Promise<void> {
    // 上传前没有服务端状态可清；上传成功后对象已被消息引用，删除消息由会话侧负责。
  },

  async send(attachment, options): Promise<CompleteAttachment> {
    // 先缩图再上传：上游的图片体积限制比本服务更紧，原图直传会在模型那一步才失败。
    const prepared = await shrinkImageForUpload(attachment.file);
    const uploaded = await uploadAttachment(prepared, options?.signal);
    const content =
      uploaded.kind === 'image'
        ? [
            {
              type: 'image' as const,
              id: uploaded.id,
              image: attachmentUrl(uploaded.id),
              filename: uploaded.name,
            },
          ]
        : [
            {
              type: 'file' as const,
              id: uploaded.id,
              filename: uploaded.name,
              data: attachmentUrl(uploaded.id),
              sourceType: 'url' as const,
              mimeType: uploaded.content_type,
            },
          ];

    return {
      id: uploaded.id,
      type: uploaded.kind === 'image' ? 'image' : 'document',
      name: uploaded.name,
      contentType: uploaded.content_type,
      file: attachment.file,
      status: { type: 'complete' },
      content,
    };
  },
};

/** 从 assistant-ui 的发送消息里提取要落库的元数据。 */
export function storedAttachmentsFromRuntime(
  attachments: ReadonlyArray<{ id: string; name?: string; contentType?: string; type?: string }> | undefined | null
): MessageAttachment[] {
  return (attachments ?? []).map((attachment) => ({
    id: attachment.id,
    name: attachment.name?.trim() || '附件',
    contentType: attachment.contentType ?? '',
    // assistant-ui 把非图片统一叫 document；这里按图片/文本两类存，渲染时只需区分预览方式。
    kind: attachment.type === 'image' ? 'image' : 'text',
    size: uploadedAttachmentSizes.get(attachment.id) ?? 0,
  }));
}

/** 本地消息记录 → 请求里的附件引用（只发 id）。 */
export function toChatAttachmentRefs(
  attachments: readonly MessageAttachment[] | undefined | null
): Array<{ id: string }> {
  return (attachments ?? []).map((attachment) => ({ id: attachment.id }));
}

/**
 * 本地消息记录 → assistant-ui 的消息附件（用于历史与乐观消息的缩略图）。
 *
 * 内容部件的 URL 指向服务端端点而不是 base64：刷新后仍然有效，也不占 IndexedDB。
 */
export interface RuntimeAttachment {
  id: string;
  type: 'image' | 'document';
  name: string;
  contentType: string;
  status: { type: 'complete' };
  content: NonNullable<CompleteAttachment['content']>;
}

export function toRuntimeAttachments(
  attachments: readonly MessageAttachment[] | undefined | null
): RuntimeAttachment[] {
  return (attachments ?? []).map((attachment) => ({
    id: attachment.id,
    type: attachment.kind === 'image' ? ('image' as const) : ('document' as const),
    name: attachment.name,
    contentType: attachment.contentType,
    status: { type: 'complete' as const },
    content:
      attachment.kind === 'image'
        ? [
            {
              type: 'image' as const,
              id: attachment.id,
              image: attachmentUrl(attachment.id),
              filename: attachment.name,
            },
          ]
        : [
            {
              type: 'file' as const,
              id: attachment.id,
              filename: attachment.name,
              data: attachmentUrl(attachment.id),
              sourceType: 'url' as const,
              mimeType: attachment.contentType || 'text/plain',
            },
          ],
  }));
}
