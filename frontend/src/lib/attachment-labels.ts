/**
 * 附件 UI 的中文文案。
 *
 * 附件组件是从 assistant-ui 模板接过来的，模板里 `Preview {name}`、`Remove {name}`、
 * `Upload failed` 都是英文。这个产品其余界面是中文，混排既突兀，读屏用户在「移除」
 * 按钮上也会听到英文。集中在这里既方便统一，也能脱离 jsdom 做纯函数测试。
 */

export type AttachmentTypeLabel = 'image' | 'document' | 'file';

/** 未知类型不把内部 type 字符串直接念给用户，统一退回「附件」。 */
export function attachmentTypeLabel(type: string): string {
  switch (type) {
    case 'image':
      return '图片';
    case 'document':
      return '文档';
    case 'file':
      return '文件';
    default:
      return '附件';
  }
}

export interface AttachmentTileLabelInput {
  name: string;
  type: string;
  /** 有 blob URL / 可打开预览时才是「预览」，否则只是附件名称。 */
  hasPreview: boolean;
  uploading?: boolean;
  error?: boolean;
}

export function attachmentTileLabel({
  name,
  type,
  hasPreview,
  uploading = false,
  error = false,
}: AttachmentTileLabelInput): string {
  const kind = attachmentTypeLabel(type);
  const base = hasPreview ? `预览${kind}：${name}` : `${kind}：${name}`;
  if (error) return `${base}，上传失败`;
  if (uploading) return `${base}，上传中`;
  return base;
}

export function attachmentRemoveLabel(name: string): string {
  return `移除附件 ${name}`;
}

export function attachmentPreviewTitle(name: string): string {
  return `预览附件 ${name}`;
}

/** 上传错误优先用运行时给的原因，没有就本地化兜底，不要显示 "Upload failed"。 */
export function attachmentUploadError(message?: string | null): string {
  return message?.trim() || '上传失败';
}

/**
 * 附件数量超出单条消息上限时的提示。
 *
 * 数量上限来自服务端（`settings.attachment_max_per_message`，默认 6）。超限不应该
 * 静默截断——用户以为自己发了 8 张图，模型只看到 6 张，回答出问题也无从解释。
 */
export function attachmentCountLimitMessage(limit: number): string {
  return `一条消息最多 ${limit} 个附件，请先移除多余的再发送。`;
}
