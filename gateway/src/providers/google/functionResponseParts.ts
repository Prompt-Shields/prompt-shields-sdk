/**
 * PS fork (#73): multimodal function responses on Gemini. A Chat Completions
 * `tool` message whose content holds images or documents (`image_url`
 * parts, as the Messages adapter sends a Read tool result with a
 * screenshot or a PDF) becomes ONE `functionResponse` whose `parts` carry
 * the media, next to the text in `response.content`:
 *
 *   { functionResponse: { name, response: { content },
 *       parts: [{ inlineData: { mimeType, data, displayName } }] } }
 *
 * Gemini serves this from the Gemini 3 series on (Gemini API and Vertex AI,
 * "multimodal function responses"). For older models the Messages adapter
 * keeps sending the media in a user message after the tool messages
 * (`supportsMultimodalFunctionResponse` is false), and a `tool` message
 * with media sent straight to such a model keeps its text only.
 */

/** Gemini major version from a model id (`gemini-3-pro-preview` → 3). */
function geminiMajorVersion(model: unknown): number | undefined {
  if (typeof model !== 'string') return undefined;
  const m = /(?:^|\/)gemini-(\d+)(?:[.\-]|$)/i.exec(model);
  return m ? Number(m[1]) : undefined;
}

export function supportsMultimodalFunctionResponse(model: unknown): boolean {
  const major = geminiMajorVersion(model);
  return major !== undefined && major >= 3;
}

/** Gemini MIME type from a URL's extension, for `fileData` parts. */
const EXT_MIME: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  webp: 'image/webp',
  gif: 'image/gif',
  pdf: 'application/pdf',
  txt: 'text/plain',
};

function mimeFromUrl(url: string): string | undefined {
  const ext = /\.([a-z0-9]+)(?:[?#]|$)/i.exec(url)?.[1]?.toLowerCase();
  return ext ? EXT_MIME[ext] : undefined;
}

/** An `image_url` content part as a Gemini inlineData / fileData part. */
function mediaPart(part: any, displayName: string): Record<string, any> | null {
  const url = part?.image_url?.url;
  if (typeof url !== 'string' || !url) return null;
  if (url.startsWith('data:')) {
    const [prefix, data] = url.split(';base64,');
    if (!data) return null;
    return {
      inlineData: { mimeType: prefix.slice(5), data, displayName },
    };
  }
  if (/^(gs|https?):\/\//.test(url)) {
    return {
      fileData: {
        mimeType:
          part.image_url.mime_type || mimeFromUrl(url) || 'application/pdf',
        fileUri: url,
        displayName,
      },
    };
  }
  return null;
}

/**
 * The Gemini parts for one Chat Completions `tool` message: string content
 * and text-only arrays as before (one functionResponse per text part);
 * content with media as one functionResponse carrying the media in `parts`
 * when the model supports it, else its text only.
 */
export function toolMessageParts(
  content: unknown,
  name: string,
  model: unknown
): any[] {
  if (typeof content === 'string') {
    return [{ functionResponse: { name, response: { content } } }];
  }
  if (!Array.isArray(content)) return [];
  const media = content.filter((p: any) => p && p.type !== 'text');
  if (!media.length) {
    return content.map((p: any) => ({
      functionResponse: { name, response: { content: p?.text } },
    }));
  }
  const text = content
    .filter((p: any) => p?.type === 'text')
    .map((p: any) => p.text ?? '')
    .join('\n');
  const parts: Record<string, any>[] = [];
  if (supportsMultimodalFunctionResponse(model)) {
    media.forEach((p: any) => {
      const part = mediaPart(p, `${name}-attachment-${parts.length + 1}`);
      if (part) parts.push(part);
    });
  }
  return [
    {
      functionResponse: {
        name,
        response: { content: text },
        ...(parts.length && { parts }),
      },
    },
  ];
}
