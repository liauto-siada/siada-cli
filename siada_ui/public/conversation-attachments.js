const types = {
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif',
  txt: 'text/plain', md: 'text/markdown', csv: 'text/csv', json: 'application/json',
  pdf: 'application/pdf',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
};

export const attachmentAccept = Object.keys(types).map((extension) => `.${extension}`).join(',');
export function attachmentMimeType(file) {
  const extension = file.name.split('.').pop()?.toLowerCase();
  return Object.hasOwn(types, extension) ? types[extension] : undefined;
}
export const isTextAttachment = (type) => type.startsWith('text/') || type === 'application/json';

export function attachmentDataURL(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error(`无法读取附件「${file.name}」。`));
    reader.onload = () => resolve(reader.result);
    reader.readAsDataURL(file.slice(0, file.size, attachmentMimeType(file)));
  });
}

export function validateConversationFiles(files) {
  if (files.length > 10) throw new Error('每条消息最多支持 10 个附件。');
  let size = 0;
  let textSize = 0;
  for (const file of files) {
    const type = attachmentMimeType(file);
    if (!type || !file.size || file.name.length > 255) throw new Error(`不支持附件「${file.name}」。`);
    size += file.size;
    if (isTextAttachment(type)) textSize += file.size;
  }
  if (size > 12 * 1024 * 1024) throw new Error('附件合计不能超过 12 MiB。');
  if (textSize > 256 * 1024) throw new Error('文本附件合计不能超过 256 KiB。');
}

export async function conversationFileBlocks(files, capabilities) {
  validateConversationFiles(files);
  return Promise.all(files.map(async (file) => {
    const mimeType = attachmentMimeType(file);
    const uri = `attachment:///${encodeURIComponent(file.name)}`;
    const image = mimeType.startsWith('image/');
    if (!(image ? capabilities.image : capabilities.embeddedContext)) {
      throw new Error(`当前 Agent 无法读取附件「${file.name}」。`);
    }
    if (isTextAttachment(mimeType)) {
      let text;
      try { text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()); }
      catch { throw new Error(`文本附件「${file.name}」须使用 UTF-8。`); }
      return { type: 'resource', resource: { uri, mimeType, text } };
    }
    const data = (await attachmentDataURL(file)).split(',')[1];
    return image ? { type: 'image', uri, mimeType, data } : { type: 'resource', resource: { uri, mimeType, blob: data } };
  }));
}